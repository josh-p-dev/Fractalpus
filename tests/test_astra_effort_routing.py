"""Deterministic unit tests for proportional Astra effort routing and git diff fallback."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script_module(name: str, filename: str):
    path = REPO_ROOT / "scripts" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


invoke_astra_portable = _load_script_module("invoke_astra_portable", "invoke_astra_portable.py")
jev_gates = _load_script_module("jev_gates", "jev_gates.py")


def _run_git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("files", "expected_min_effort"),
    [
        (["scripts/foo.py"], "medium"),
        (["hooks/bar.py"], "high"),
        (["src/cul/engine.py"], "medium"),
        (["pkg/my_bus.py"], "medium"),
        (["src/bus/main.py"], "medium"),
    ],
)
def test_core_diff_pass1_escalates_effort(files: list[str], expected_min_effort: str) -> None:
    result = jev_gates.resolve_proportional_sniper_effort(
        files=files,
        pass_index=1,
        active_gear="cruise",
        ledger_path=None,
        live=False,
    )
    assert jev_gates.EFFORT_RANK[result["effort"]] >= jev_gates.EFFORT_RANK[expected_min_effort]
    assert result["should_invoke"] is True
    assert result["reason"] != "pass1_low_default"


@pytest.mark.parametrize("files", [["docs/guide.md"], ["README.md"], ["docs/bus.md"], ["docs/calculus.md"]])
def test_docs_only_pass1_skips(files: list[str]) -> None:
    result = jev_gates.resolve_proportional_sniper_effort(
        files=files,
        pass_index=1,
        ledger_path=None,
        live=False,
    )
    assert result["effort"] == "skip"
    assert result["should_invoke"] is False
    assert result["reason"] == "mechanical_only_low_risk"


@pytest.mark.parametrize("pass_index", [2, 3])
def test_pass2_plus_deterministic_green_skips_even_on_core_code(pass_index: int) -> None:
    result = jev_gates.resolve_proportional_sniper_effort(
        files=["scripts/foo.py", "hooks/bar.py", "src/cul/engine.py", "pkg/my_bus.py"],
        pass_index=pass_index,
        deterministic_green=True,
        p0_rewrite=False,
        ledger_path=None,
        live=False,
    )
    assert result["effort"] == "skip"
    assert result["should_invoke"] is False
    assert result["reason"] == "pass_decay_deterministic_green"


def test_collect_git_diff_falls_back_to_committed_branch_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test User")

    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial commit")

    _run_git(repo, "checkout", "-b", "feature/sample")
    sample = repo / "scripts" / "sample.py"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text("def hello() -> str:\n    return 'hi'\n", encoding="utf-8")
    _run_git(repo, "add", "scripts/sample.py")
    _run_git(repo, "commit", "-m", "add sample script")

    files, diff_text = invoke_astra_portable._collect_git_diff(repo)

    assert files == ["scripts/sample.py"]
    assert "sample.py" in diff_text
    assert "def hello()" in diff_text


def test_collect_git_diff_uncommitted_includes_untracked_and_no_fallback(tmp_path: Path) -> None:
    repo = tmp_path / "repo_uncommitted"
    repo.mkdir()

    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "test@example.com")
    _run_git(repo, "config", "user.name", "Test User")

    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial commit")

    _run_git(repo, "checkout", "-b", "feature/readme-only")
    (repo / "README.md").write_text("updated\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "docs only commit")

    untracked = repo / "scripts" / "foo.py"
    untracked.parent.mkdir(parents=True, exist_ok=True)
    untracked.write_text("x = 1\n", encoding="utf-8")

    files, _ = invoke_astra_portable._collect_git_diff(repo, uncommitted=True)
    assert files == ["scripts/foo.py"]
    assert "README.md" not in files

    route = jev_gates.resolve_proportional_sniper_effort(
        files=files,
        pass_index=1,
        ledger_path=None,
        live=False,
    )
    assert route["should_invoke"] is True
    assert jev_gates.EFFORT_RANK[route["effort"]] >= jev_gates.EFFORT_RANK["medium"]
