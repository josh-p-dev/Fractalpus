"""Unit tests for the incremental CI test selector (w29b)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.ci_local import main as ci_local_main
from fractalpus.incremental_ci import (
    build_import_graph,
    discover_changed_files,
    select_affected_tests,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")


def test_discover_changed_files_git_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)

    (repo / "src").mkdir()
    tracked = repo / "src" / "tracked.py"
    tracked.write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    # Modify a tracked file
    tracked.write_text("x = 2\n", encoding="utf-8")

    # Stage a new file
    staged = repo / "src" / "staged.py"
    staged.write_text("y = 1\n", encoding="utf-8")
    _git(repo, "add", "src/staged.py")

    # Add an untracked file
    untracked = repo / "untracked.py"
    untracked.write_text("z = 1\n", encoding="utf-8")

    changed = discover_changed_files(repo, "HEAD")
    expected = sorted(["src/staged.py", "src/tracked.py", "untracked.py"])
    assert changed == expected
    assert all("\\" not in p for p in changed)


def test_build_import_graph_direct_and_relative(tmp_path: Path) -> None:
    pkg = tmp_path / "fractalpus"
    tests = tmp_path / "tests"
    pkg.mkdir()
    tests.mkdir()

    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "b.py").write_text("from . import a\n\ndef fn():\n    return a.VALUE\n", encoding="utf-8")
    (pkg / "broken.py").write_text("def oops(:\n", encoding="utf-8")
    (tests / "test_combo.py").write_text(
        "import fractalpus.a\nfrom fractalpus.b import fn\n\ndef test_ok():\n    assert fn() == 1\n",
        encoding="utf-8",
    )

    graph = build_import_graph(tmp_path)

    assert "fractalpus/a.py" in graph.get("fractalpus/b.py", set())
    assert "fractalpus/a.py" in graph.get("tests/test_combo.py", set())
    assert "fractalpus/b.py" in graph.get("tests/test_combo.py", set())
    assert "fractalpus/broken.py" not in graph or not graph["fractalpus/broken.py"]


def test_select_affected_tests_direct_test_edit(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_alpha.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (tests / "test_beta.py").write_text("def test_b(): pass\n", encoding="utf-8")

    result = select_affected_tests(tmp_path, ["tests/test_alpha.py"])

    assert result["fallback_full_suite"] is False
    assert "tests/test_alpha.py" in result["selected_tests"]
    assert "tests/test_beta.py" not in result["selected_tests"]


def test_select_affected_tests_direct_and_transitive_import(tmp_path: Path) -> None:
    pkg = tmp_path / "fractalpus"
    tests = tmp_path / "tests"
    pkg.mkdir()
    tests.mkdir()

    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("X = 1\n", encoding="utf-8")
    (pkg / "b.py").write_text("from fractalpus.a import X\nY = X + 1\n", encoding="utf-8")
    (tests / "test_b.py").write_text(
        "from fractalpus.b import Y\n\ndef test_y():\n    assert Y == 2\n",
        encoding="utf-8",
    )
    (tests / "test_unrelated.py").write_text("def test_u(): pass\n", encoding="utf-8")

    result = select_affected_tests(tmp_path, ["fractalpus/a.py"])

    assert result["fallback_full_suite"] is False
    assert "tests/test_b.py" in result["selected_tests"]
    assert "tests/test_unrelated.py" not in result["selected_tests"]


@pytest.mark.parametrize(
    "trigger_file",
    ["pyproject.toml", "fractalpus.config.json", "hooks/guard.py"],
)
def test_select_affected_tests_fail_closed_triggers(
    tmp_path: Path, trigger_file: str
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_one.py").write_text("def test_1(): pass\n", encoding="utf-8")

    result = select_affected_tests(tmp_path, [trigger_file])

    assert result["fallback_full_suite"] is True
    assert isinstance(result["rationale"], str) and result["rationale"].strip() != ""


def test_select_affected_tests_force_all(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_one.py").write_text("def test_1(): pass\n", encoding="utf-8")
    (tests / "test_two.py").write_text("def test_2(): pass\n", encoding="utf-8")

    result = select_affected_tests(tmp_path, ["tests/test_one.py"], force_all=True)

    assert result["fallback_full_suite"] is True
    assert set(result["selected_tests"]) >= {"tests/test_one.py", "tests/test_two.py"}


def test_ci_local_cli_changed_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    _init_git_repo(repo)

    alpha = repo / "tests" / "test_alpha.py"
    alpha.write_text("def test_a(): pass\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")

    alpha.write_text("def test_a(): assert True\n", encoding="utf-8")

    rc = ci_local_main(["--repo", str(repo), "--changed", "--base", "HEAD", "--json"])
    assert rc == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    for key in ("changed_files", "selected_tests", "fallback_full_suite", "rationale"):
        assert key in payload
