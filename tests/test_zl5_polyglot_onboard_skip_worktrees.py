"""Tests ensuring `.worktrees` and `worktrees` are skipped by polyglot onboarding."""

from __future__ import annotations

from pathlib import Path

from fractalpus.polyglot_onboard import (
    SKIP_DIRS,
    _has_non_fractalpus_entries,
    _scan_python_tests,
    detect_polyglot_stacks,
)


def test_skip_dirs_includes_worktrees_directories() -> None:
    assert ".worktrees" in SKIP_DIRS
    assert "worktrees" in SKIP_DIRS


def test_detect_polyglot_stacks_skips_worktrees(tmp_path: Path) -> None:
    # Real top-level Python manifest
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "sample-root"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    # Real nested Go service that should still be detected
    api_dir = tmp_path / "services" / "api"
    api_dir.mkdir(parents=True)
    (api_dir / "go.mod").write_text("module example.com/api\n\ngo 1.22\n", encoding="utf-8")

    # Manifests strictly inside ignored worktree directories
    for wt_dir in (tmp_path / ".worktrees" / "feat-a", tmp_path / "worktrees" / "feat-b"):
        wt_dir.mkdir(parents=True)
        (wt_dir / "Cargo.toml").write_text(
            '[package]\nname = "ignored"\nversion = "0.1.0"\n',
            encoding="utf-8",
        )
        (wt_dir / "package.json").write_text(
            '{"name": "ignored", "version": "0.1.0"}\n',
            encoding="utf-8",
        )
        (wt_dir / "go.mod").write_text(
            "module example.com/ignored\n\ngo 1.22\n",
            encoding="utf-8",
        )

    stacks = detect_polyglot_stacks(tmp_path)
    roots = [str(stack["root"]) for stack in stacks]
    languages = {str(stack["language"]) for stack in stacks}

    assert "." in roots
    assert "services/api" in roots
    assert "python" in languages
    assert "go" in languages

    for root in roots:
        assert root != ".worktrees"
        assert not root.startswith(".worktrees/")
        assert root != "worktrees"
        assert not root.startswith("worktrees/")

    assert "rust" not in languages
    assert "javascript" not in languages
    assert "typescript" not in languages


def test_scan_python_tests_skips_worktrees_under_tests(tmp_path: Path) -> None:
    hidden_a = tmp_path / "tests" / ".worktrees" / "test_hidden.py"
    hidden_b = tmp_path / "tests" / "worktrees" / "test_hidden2.py"
    hidden_a.parent.mkdir(parents=True)
    hidden_b.parent.mkdir(parents=True)

    content = "import pytest\n\ndef test_hidden() -> None:\n    assert pytest is not None\n"
    hidden_a.write_text(content, encoding="utf-8")
    hidden_b.write_text(content, encoding="utf-8")

    assert _scan_python_tests(tmp_path) == (False, False)


def test_has_non_fractalpus_entries_ignores_worktrees(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".ops").mkdir()
    (tmp_path / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (tmp_path / ".worktrees").mkdir()
    (tmp_path / "worktrees").mkdir()

    assert _has_non_fractalpus_entries(tmp_path) is False
