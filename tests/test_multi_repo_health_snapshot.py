"""Behavioral tests for SO-3 Multi-Repo Workspace Health Snapshot (#5644)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import projects_cmd
from fractalpus.projects.multi_repo_health_snapshot import (
    MULTI_REPO_HEALTH_SNAPSHOT_SCHEMA_VERSION,
    collect_multi_repo_health_snapshot,
    format_multi_repo_health_snapshot,
    is_forbidden_path,
)


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Fractalpus Test",
            "GIT_AUTHOR_EMAIL": "test@fractalpus.local",
            "GIT_COMMITTER_NAME": "Fractalpus Test",
            "GIT_COMMITTER_EMAIL": "test@fractalpus.local",
        }
    )
    return env


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo_with_origin(tmp_path: Path, name: str = "repo") -> tuple[Path, Path]:
    """Create a bare origin remote and a local clone on branch ``main``."""
    bare = tmp_path / f"{name}_origin.git"
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-b", "main")

    seed = tmp_path / f"{name}_seed"
    _git(tmp_path, "clone", str(bare), str(seed))
    _git(seed, "checkout", "-B", "main")
    (seed / "README.md").write_text("# test repo\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "-m", "initial commit")
    _git(seed, "push", "-u", "origin", "main")

    repo = tmp_path / name
    _git(tmp_path, "clone", str(bare), str(repo))
    _git(repo, "checkout", "main")
    return bare, repo


def _advance_origin(tmp_path: Path, bare: Path, name: str = "advancer") -> None:
    """Push one new commit to ``origin/main`` from a separate clone."""
    other = tmp_path / name
    _git(tmp_path, "clone", str(bare), str(other))
    _git(other, "checkout", "main")
    (other / "upstream.txt").write_text("upstream change\n", encoding="utf-8")
    _git(other, "add", "upstream.txt")
    _git(other, "commit", "-m", "advance origin main")
    _git(other, "push", "origin", "main")


def _workspace_by_path(snapshot: dict[str, Any], target: Path) -> dict[str, Any]:
    target_resolved = target.resolve()
    for ws in snapshot["workspaces"]:
        if Path(ws["path"]).resolve() == target_resolved:
            return ws
    raise AssertionError(
        f"Workspace {target} not found in {[w['path'] for w in snapshot['workspaces']]}"
    )


def _issue_codes(ws: dict[str, Any]) -> set[str]:
    return {str(issue.get("code", "")) for issue in ws.get("issues", [])}


def test_clean_synced_repo_is_healthy(tmp_path: Path) -> None:
    _, repo = _init_repo_with_origin(tmp_path, "clean_repo")

    snapshot = collect_multi_repo_health_snapshot(
        workspace_paths=[repo],
        expected_version="1.2.3",
    )

    assert snapshot["ok"] is True
    assert snapshot["schema_version"] == MULTI_REPO_HEALTH_SNAPSHOT_SCHEMA_VERSION
    assert snapshot["summary"]["total_workspaces"] == 1
    assert snapshot["summary"]["healthy"] == 1
    assert snapshot["summary"]["degraded"] == 0
    assert snapshot["summary"]["unhealthy"] == 0
    assert snapshot["summary"]["missing"] == 0
    assert snapshot["summary"]["overall_status"] == "healthy"

    ws = _workspace_by_path(snapshot, repo)
    assert ws["status"] == "healthy"
    assert ws["branch"] == "main"
    assert ws["ahead_of_origin_main"] == 0
    assert ws["behind_origin_main"] == 0
    assert ws["dirty_count"] == 0
    assert ws["orphaned_worktrees_count"] == 0
    assert ws["version_skew"] is False
    assert ws["stale_locks"] == []


def test_behind_origin_main_is_degraded(tmp_path: Path) -> None:
    bare, repo = _init_repo_with_origin(tmp_path, "behind_repo")
    _advance_origin(tmp_path, bare, "behind_advancer")
    _git(repo, "fetch", "origin")

    snapshot = collect_multi_repo_health_snapshot(workspace_paths=[repo])

    ws = _workspace_by_path(snapshot, repo)
    assert ws["status"] == "degraded"
    assert ws["behind_origin_main"] >= 1
    assert ws["ahead_of_origin_main"] == 0
    assert len(ws["issues"]) >= 1
    assert any(
        "behind" in str(issue.get("code", "")).lower()
        or "behind" in str(issue.get("message", "")).lower()
        for issue in ws["issues"]
    )
    assert snapshot["summary"]["degraded"] == 1
    assert snapshot["summary"]["overall_status"] == "degraded"


def test_dirty_orphaned_worktree_and_stale_locks(tmp_path: Path) -> None:
    _, repo = _init_repo_with_origin(tmp_path, "troubled_repo")

    # Dirty working tree (untracked + modified file).
    (repo / "README.md").write_text("# modified\n", encoding="utf-8")
    (repo / "scratch.txt").write_text("untracked\n", encoding="utf-8")

    # Create a linked git worktree and delete its directory so it becomes prunable/orphaned.
    wt_dir = tmp_path / "orphaned_wt"
    _git(repo, "worktree", "add", "-b", "wt-branch", str(wt_dir), "HEAD")
    shutil.rmtree(wt_dir)
    assert not wt_dir.exists()

    # Create stale lockfiles backdated by 3600 seconds.
    old_mtime = time.time() - 3600.0
    index_lock = repo / ".git" / "index.lock"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    bus_lock = ops_dir / "bus.lock"
    index_lock.write_text("locked\n", encoding="utf-8")
    bus_lock.write_text("locked\n", encoding="utf-8")
    os.utime(index_lock, (old_mtime, old_mtime))
    os.utime(bus_lock, (old_mtime, old_mtime))

    snapshot = collect_multi_repo_health_snapshot(
        workspace_paths=[repo],
        stale_lock_age_seconds=900.0,
    )

    ws = _workspace_by_path(snapshot, repo)
    assert ws["status"] == "unhealthy"
    assert ws["dirty_count"] >= 1
    assert ws["orphaned_worktrees_count"] >= 1
    assert len(ws["stale_locks"]) >= 2
    assert all(float(lock["age_seconds"]) >= 900.0 for lock in ws["stale_locks"])
    assert snapshot["summary"]["unhealthy"] == 1
    assert snapshot["summary"]["overall_status"] == "unhealthy"


def test_plugin_version_skew_is_degraded(tmp_path: Path) -> None:
    _, repo = _init_repo_with_origin(tmp_path, "skew_repo")
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"plugin_version": "0.0.1-old"}),
        encoding="utf-8",
    )

    snapshot = collect_multi_repo_health_snapshot(
        workspace_paths=[repo],
        expected_version="9.9.9",
    )

    ws = _workspace_by_path(snapshot, repo)
    assert ws["version_skew"] is True
    assert ws["observed_version"] == "0.0.1-old"
    assert ws["expected_version"] == "9.9.9"
    assert ws["status"] == "degraded"
    assert snapshot["summary"]["degraded"] == 1


def test_snapshot_is_strictly_read_only_zero_mutation(tmp_path: Path) -> None:
    _, repo = _init_repo_with_origin(tmp_path, "readonly_repo")
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    stale_lock = repo / ".git" / "index.lock"
    stale_lock.write_text("stale\n", encoding="utf-8")
    old_mtime = time.time() - 3600.0
    os.utime(stale_lock, (old_mtime, old_mtime))

    index_path = repo / ".git" / "index"
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    status_before = _git(repo, "status", "--porcelain").stdout
    index_bytes_before = index_path.read_bytes()
    index_mtime_before = index_path.stat().st_mtime_ns
    lock_exists_before = stale_lock.exists()
    lock_mtime_before = stale_lock.stat().st_mtime_ns

    snapshot = collect_multi_repo_health_snapshot(workspace_paths=[repo])
    assert snapshot["ok"] is True

    head_after = _git(repo, "rev-parse", "HEAD").stdout.strip()
    status_after = _git(repo, "status", "--porcelain").stdout
    index_bytes_after = index_path.read_bytes()
    index_mtime_after = index_path.stat().st_mtime_ns
    lock_exists_after = stale_lock.exists()
    lock_mtime_after = stale_lock.stat().st_mtime_ns

    assert head_after == head_before
    assert status_after == status_before
    assert index_bytes_after == index_bytes_before
    assert index_mtime_after == index_mtime_before
    assert lock_exists_after == lock_exists_before
    assert lock_mtime_after == lock_mtime_before


@pytest.mark.parametrize(
    "relative_secret",
    [
        ".env",
        "credentials/service",
        "certs/server.pem",
        "my_secret",
    ],
)
def test_forbidden_secret_paths_are_rejected(tmp_path: Path, relative_secret: str) -> None:
    secret_path = tmp_path / relative_secret
    assert is_forbidden_path(secret_path) is True

    snapshot = collect_multi_repo_health_snapshot(workspace_paths=[secret_path])

    assert snapshot["ok"] is True
    assert len(snapshot["workspaces"]) == 1
    ws = snapshot["workspaces"][0]
    assert ws["status"] == "unhealthy"
    assert "forbidden_path" in _issue_codes(ws)
    assert snapshot["summary"]["unhealthy"] == 1
    assert snapshot["summary"]["overall_status"] == "unhealthy"


def test_missing_workspace_path_reports_missing(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist_workspace"
    assert not missing_path.exists()

    snapshot = collect_multi_repo_health_snapshot(workspace_paths=[missing_path])

    assert snapshot["ok"] is True
    ws = snapshot["workspaces"][0]
    assert ws["status"] == "missing"
    assert snapshot["summary"]["missing"] == 1
    assert snapshot["summary"]["overall_status"] == "unhealthy"


def test_cli_projects_health_json_and_plain_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bare, behind_repo = _init_repo_with_origin(tmp_path, "cli_behind")
    _advance_origin(tmp_path, bare, "cli_advancer")
    _git(behind_repo, "fetch", "origin")

    _, clean_repo = _init_repo_with_origin(tmp_path, "cli_clean")

    # --json output
    rc_json = cli_main(
        [
            "projects",
            "health",
            "--repo",
            str(clean_repo),
            "--repo",
            str(behind_repo),
            "--expected-version",
            "1.0.0",
            "--json",
        ]
    )
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)
    assert payload["ok"] is True
    assert payload["schema_version"] == "multi_repo_health_snapshot.v1"
    summary = payload["summary"]
    assert summary["total_workspaces"] == 2
    assert summary["healthy"] == 1
    assert summary["degraded"] == 1
    assert summary["unhealthy"] == 0
    assert summary["missing"] == 0
    assert summary["overall_status"] == "degraded"

    # Plain-English formatted output
    rc_text = cli_main(
        [
            "projects",
            "health",
            "--repo",
            str(clean_repo),
            "--repo",
            str(behind_repo),
            "--expected-version",
            "1.0.0",
        ]
    )
    out_text = capsys.readouterr().out
    assert rc_text == 0
    assert "degraded" in out_text.lower()
    assert "healthy" in out_text.lower()
    assert "main" in out_text

    # Direct formatter sanity check
    formatted = format_multi_repo_health_snapshot(payload)
    assert "degraded" in formatted.lower()
    assert "main" in formatted


def test_projects_cmd_health_direct_entrypoint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, clean_repo = _init_repo_with_origin(tmp_path, "direct_cmd_repo")

    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    projects_cmd.register_parser(subparsers)

    ns = parser.parse_args(
        [
            "projects",
            "health",
            "--repo",
            str(clean_repo),
            "--expected-version",
            "1.0.0",
            "--json",
        ]
    )
    rc = projects_cmd.cmd_projects(ns)
    out = capsys.readouterr().out

    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["schema_version"] == MULTI_REPO_HEALTH_SNAPSHOT_SCHEMA_VERSION
    assert payload["summary"]["total_workspaces"] == 1
    assert payload["summary"]["healthy"] == 1
    assert payload["summary"]["overall_status"] == "healthy"
    assert payload["workspaces"][0]["status"] == "healthy"
    assert payload["workspaces"][0]["branch"] == "main"
