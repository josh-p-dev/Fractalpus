"""Behavioral tests for ``fractalpus worktree-gc`` (BH-14A / #9536)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.commands import get_command_spec, register_all_commands
from fractalpus.commands.worktree_gc_cmd import (
    COMMAND_SPEC,
    cmd_worktree_gc,
    register_parser,
    run_worktree_gc,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def test_command_spec_discovery() -> None:
    assert COMMAND_SPEC.name == "worktree-gc"
    assert COMMAND_SPEC.group == "ops"
    assert callable(COMMAND_SPEC.register_parser)
    assert callable(COMMAND_SPEC.handler)

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="cmd", required=True)
    register_parser(subparsers)
    args = parser.parse_args(["worktree-gc", "--repo-root", ".", "--dry-run", "--json"])
    assert args.dry_run is True
    assert args.as_json is True
    assert args.func is cmd_worktree_gc


def test_dry_run_and_protections_and_real_remove(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_repo(tmp_path)
    wt_detached = tmp_path / "wt-detached"
    wt_locked = tmp_path / "wt-locked"
    wt_branch = tmp_path / "wt-branch"

    _git(repo, "worktree", "add", "--detach", str(wt_detached), "HEAD")
    _git(repo, "worktree", "add", "--detach", str(wt_locked), "HEAD")
    _git(repo, "worktree", "lock", "--reason", "in-use", str(wt_locked))
    _git(repo, "worktree", "add", "-b", "feat/keep", str(wt_branch), "HEAD")

    # Simulate cwd inside repo (main worktree)
    monkeypatch.chdir(repo)

    # Dry-run: nothing removed
    dry_report = run_worktree_gc(repo, dry_run=True, active_cwd=repo)
    assert dry_report["dry_run"] is True
    assert dry_report["summary"]["removed"] == 0
    assert wt_detached.exists()
    assert wt_locked.exists()
    assert wt_branch.exists()

    by_path = {Path(w["path"]).resolve(): w for w in dry_report["worktrees"]}
    assert by_path[repo.resolve()]["status"] == "main"
    assert by_path[repo.resolve()]["action"] == "skipped"
    assert by_path[wt_locked.resolve()]["status"] == "locked"
    assert by_path[wt_locked.resolve()]["action"] == "skipped"
    assert by_path[wt_detached.resolve()]["status"] == "detached"
    assert by_path[wt_detached.resolve()]["action"] == "skipped"
    assert by_path[wt_branch.resolve()]["action"] == "skipped"

    # CLI JSON output mode
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="cmd", required=True)
    register_parser(subparsers)
    args = parser.parse_args(["worktree-gc", "--repo-root", str(repo), "--dry-run", "--json"])
    assert cmd_worktree_gc(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "1.0"
    assert payload["summary"]["locked"] == 1
    assert payload["summary"]["detached"] == 1

    # Real apply: removes only unlocked detached worktree
    apply_report = run_worktree_gc(repo, dry_run=False, active_cwd=repo)
    assert apply_report["summary"]["removed"] == 1
    assert apply_report["errors"] == []
    assert not wt_detached.exists()
    assert wt_locked.exists()
    assert wt_branch.exists()

    listed = _git(repo, "worktree", "list", "--porcelain").stdout
    assert "wt-detached" not in listed
    assert "wt-locked" in listed
    assert "wt-branch" in listed


def test_active_detached_worktree_is_protected(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_active = tmp_path / "wt-active"
    _git(repo, "worktree", "add", "--detach", str(wt_active), "HEAD")

    report = run_worktree_gc(repo, dry_run=False, active_cwd=wt_active)
    assert report["summary"]["removed"] == 0
    assert wt_active.exists()
    by_path = {Path(w["path"]).resolve(): w for w in report["worktrees"]}
    assert by_path[wt_active.resolve()]["status"] == "active"
    assert by_path[wt_active.resolve()]["action"] == "skipped"


def test_live_commands_entrypoint_dispatches_worktree_gc(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_repo(tmp_path)
    wt_detached = tmp_path / "wt-detached-live"
    _git(repo, "worktree", "add", "--detach", str(wt_detached), "HEAD")

    spec = get_command_spec("worktree-gc")
    assert spec is not None
    assert spec.name == "worktree-gc"
    assert spec.group == "ops"
    assert spec.handler is cmd_worktree_gc

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="cmd", required=True)
    registered = register_all_commands(subparsers)
    assert "worktree-gc" in registered

    args = parser.parse_args(
        ["worktree-gc", "--repo-root", str(repo), "--dry-run", "--json"]
    )
    assert args.func(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "1.0"
    assert payload["dry_run"] is True
    assert payload["summary"]["detached"] == 1
    assert payload["summary"]["removed"] == 0
    assert wt_detached.exists()
