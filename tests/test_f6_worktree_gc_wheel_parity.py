"""Parity tests proving `fractalpus worktree gc` works inside a wheel without `scripts/`."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from fractalpus.commands.cli_cells.contrib_ship_cell import cmd_worktree_gc


def _init_temp_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def test_cmd_worktree_gc_uses_packaged_worktree_ops_without_scripts(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo_dir = tmp_path / "repo"
    _init_temp_git_repo(repo_dir)
    assert not (repo_dir / "scripts").exists()

    def _forbid_script_load(name: str):
        raise AssertionError(f"cmd_worktree_gc must not load scripts/{name}.py")

    monkeypatch.setattr(
        "fractalpus.commands.cli_cells.contrib_ship_cell._load_script_module",
        _forbid_script_load,
    )

    args = argparse.Namespace(
        repo=str(repo_dir),
        worktree_root=None,
        all=False,
        dry_run=True,
        json=True,
    )
    rc = cmd_worktree_gc(args)
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert "scripts/worktree_gc.py" not in out
