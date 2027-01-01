"""Tests for auto-building grounded git/PR dossiers for scope='recent_changes'."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fractalpus.humanizer.longform_podcast_portal import (
    build_recent_changes_dossier,
    produce_longform_podcast,
)
from fractalpus.podcast.smartscript_runner import run_podcast_studio


def _init_git_repo(repo_dir: Path, *, with_commits: bool = True) -> list[str]:
    """Create a real local temporary git repository and return commit SHAs."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Test Engineer"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    shas: list[str] = []
    if not with_commits:
        return shas

    samples = [
        ("alpha.py", "def alpha():\n    return 1\n", "feat: add alpha grounding helper"),
        ("beta.py", "def beta():\n    return 2\n", "fix: fail closed on empty recent dossier"),
    ]
    for filename, content, message in samples:
        (repo_dir / filename).write_text(content, encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(repo_dir), "add", filename],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(repo_dir), "commit", "-m", message],
            check=True,
            capture_output=True,
        )
        sha = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        shas.append(sha)
    return shas


def test_build_recent_changes_dossier_collects_real_commits(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shas = _init_git_repo(repo, with_commits=True)

    dossier = build_recent_changes_dossier(repo)

    assert "## Recent Commits" in dossier
    assert "feat: add alpha grounding helper" in dossier
    assert "fix: fail closed on empty recent dossier" in dossier
    for sha in shas:
        assert sha in dossier
    # No remote configured, so PR section should be omitted without stalling.
    assert "## Recent Pull Requests" not in dossier


def test_produce_longform_podcast_auto_builds_recent_changes_dossier(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    out_dir = tmp_path / "out_portal"
    _init_git_repo(repo, with_commits=True)

    receipt = produce_longform_podcast(
        topic="Recent Changes Briefing",
        out_dir=out_dir,
        source_text="",
        repo_root=repo,
        min_minutes=1,
        chapters=1,
        scope="recent_changes",
        render=False,
        deterministic=True,
    )

    assert receipt["ok"] is True
    briefing = (out_dir / "source_briefing.md").read_text(encoding="utf-8")
    assert "## Recent Commits" in briefing
    assert "feat: add alpha grounding helper" in briefing
    assert "fix: fail closed on empty recent dossier" in briefing


def test_run_podcast_studio_auto_builds_recent_changes_dossier(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    out_dir = tmp_path / "out_studio"
    _init_git_repo(repo, with_commits=True)

    receipt = run_podcast_studio(
        topic="Studio Recent Changes",
        out_dir=out_dir,
        source_text="",
        repo_root=repo,
        min_minutes=1,
        chapters=1,
        scope="recent_changes",
        render=False,
        deterministic=True,
        global_prefs_path=tmp_path / "missing_prefs.json",
    )

    assert receipt["ok"] is True
    briefing = (out_dir / "source_briefing.md").read_text(encoding="utf-8")
    assert "## Recent Commits" in briefing
    assert "feat: add alpha grounding helper" in briefing


def test_empty_git_repo_fails_closed_even_when_deterministic(tmp_path: Path) -> None:
    empty_repo = tmp_path / "empty_repo"
    _init_git_repo(empty_repo, with_commits=False)

    assert build_recent_changes_dossier(empty_repo) == ""

    with pytest.raises(ValueError, match="Empty source_text"):
        produce_longform_podcast(
            topic="Empty Repo",
            out_dir=tmp_path / "out_empty",
            source_text="",
            repo_root=empty_repo,
            min_minutes=1,
            chapters=1,
            scope="recent_changes",
            render=False,
            deterministic=True,
        )

    with pytest.raises(ValueError, match="Empty source_text"):
        run_podcast_studio(
            topic="Empty Repo Studio",
            out_dir=tmp_path / "out_empty_studio",
            source_text="",
            repo_root=empty_repo,
            min_minutes=1,
            chapters=1,
            scope="recent_changes",
            render=False,
            deterministic=True,
            global_prefs_path=tmp_path / "missing_prefs.json",
        )


def test_non_git_dir_fails_closed_with_empty_source_text(tmp_path: Path) -> None:
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()

    assert build_recent_changes_dossier(non_git) == ""

    with pytest.raises(ValueError, match="Empty source_text"):
        produce_longform_podcast(
            topic="Non Git",
            out_dir=tmp_path / "out_non_git",
            source_text="",
            repo_root=non_git,
            min_minutes=1,
            chapters=1,
            scope="recent_changes",
            render=False,
            deterministic=True,
        )


def test_explicit_source_text_wins_for_recent_changes_scope(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    out_dir = tmp_path / "out_explicit"
    _init_git_repo(repo, with_commits=True)
    explicit = "## Custom Notes\n\n- Explicit operator note with 42 verified checks.\n"

    receipt = produce_longform_podcast(
        topic="Explicit Wins",
        out_dir=out_dir,
        source_text=explicit,
        repo_root=repo,
        min_minutes=1,
        chapters=1,
        scope="recent_changes",
        render=False,
        deterministic=True,
    )

    assert receipt["ok"] is True
    briefing = (out_dir / "source_briefing.md").read_text(encoding="utf-8")
    assert "Explicit operator note with 42 verified checks." in briefing
    assert "feat: add alpha grounding helper" not in briefing


def test_subprocess_timeout_returns_empty_string_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0] if args else "git", timeout=kwargs.get("timeout", 1.0))

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    assert build_recent_changes_dossier(tmp_path, timeout_seconds=0.2) == ""
