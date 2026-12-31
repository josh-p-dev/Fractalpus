"""Behavioral tests for the zero-TTY Greenfield & Brownfield Onboarding Preflight Cell."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fractalpus.onboarding_cells import (
    PREFLIGHT_SCHEMA_VERSION,
    render_greenfield_preflight_summary,
    run_greenfield_preflight,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        timeout=30.0,
        **windows_silent_subprocess_kwargs(below_normal=False),
    )


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "preflight@example.invalid")
    _git(repo, "config", "user.name", "Preflight Test")


def test_non_git_directory_reports_blocked(tmp_path: Path) -> None:
    report = run_greenfield_preflight(tmp_path, env={})
    assert report["schema_version"] == PREFLIGHT_SCHEMA_VERSION
    assert report["mode"] == "non_git"
    assert report["git"]["initialized"] is False
    assert report["git_exclude"]["ready"] is False
    assert report["readiness_status"] == "blocked"
    assert "git init" in report["next_steps"]

    summary = render_greenfield_preflight_summary(report)
    assert "BLOCKED" in summary
    assert "non_git" in summary
    assert "git init" in summary


def test_greenfield_zero_commit_repo_with_missing_exclude(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)

    report = run_greenfield_preflight(tmp_path, env={})
    assert report["mode"] == "greenfield"
    assert report["git"]["initialized"] is True
    assert report["git"]["commit_count"] == 0
    assert report["git_exclude"]["ready"] is False
    assert ".ops/" in report["git_exclude"]["missing_patterns"]
    assert "worktrees/" in report["git_exclude"]["missing_patterns"]
    assert report["readiness_status"] == "needs_setup"
    assert "fractalpus init --non-interactive" in report["next_steps"]
    assert "fractalpus setup-keys" in report["next_steps"]

    summary = render_greenfield_preflight_summary(report)
    assert "greenfield" in summary
    assert "fractalpus init --non-interactive" in summary


def test_brownfield_repo_exclude_ready_and_polyglot_stack(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo-app"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "initial commit")

    exclude_file = repo / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    exclude_file.write_text(".ops/\nworktrees/\n", encoding="utf-8")

    dummy_sentinel = "dummy-" + "never-leak-this-value-987654"
    plugins_dir = tmp_path / "plugins"
    fp_plugin = plugins_dir / "fractalpus"
    fp_plugin.mkdir(parents=True)
    (fp_plugin / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "1.0.0"}),
        encoding="utf-8",
    )

    report = run_greenfield_preflight(
        repo,
        env={"OPENROUTER_API_KEY": dummy_sentinel},
        plugins_dir=plugins_dir,
    )

    assert report["mode"] == "brownfield"
    assert report["git"]["initialized"] is True
    assert report["git"]["commit_count"] == 1
    assert report["git"]["dirty"] is False
    assert report["git_exclude"]["exists"] is True
    assert report["git_exclude"]["ops_ignored"] is True
    assert report["git_exclude"]["worktrees_ignored"] is True
    assert report["git_exclude"]["ready"] is True
    assert report["readiness_status"] == "ready"

    stack_ids = {s["stack_id"] for s in report["stacks"]}
    assert "python" in stack_ids

    assert report["api_keys"]["any_present"] is True
    assert report["api_keys"]["providers"]["openrouter"]["present"] is True
    assert report["api_keys"]["providers"]["openrouter"]["source"] == "env"
    assert report["plugin_manifests"]["checked"] is True
    assert report["plugin_manifests"]["fractalpus_plugin_found"] is True
    assert report["plugin_manifests"]["count"] == 1

    serialized = json.dumps(report)
    summary = render_greenfield_preflight_summary(report)
    assert dummy_sentinel not in serialized
    assert dummy_sentinel not in summary
    assert "READY" in summary
    assert "brownfield" in summary
    assert "python" in summary


def test_secrets_file_presence_only_never_leaks_values(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    sentinel_val = "placeholder-" + "do-not-expose-value-123"
    secrets_file = tmp_path / "env_fixture.txt"
    secrets_file.write_text(
        f'JEV_API_KEY="{sentinel_val}"\nOPENAI_API_KEY=\n',
        encoding="utf-8",
    )

    report = run_greenfield_preflight(
        tmp_path,
        env={},
        secrets_path=secrets_file,
    )
    assert report["api_keys"]["secrets_file_exists"] is True
    assert report["api_keys"]["providers"]["jev"]["present"] is True
    assert report["api_keys"]["providers"]["jev"]["source"] == "secrets_file"
    assert report["api_keys"]["providers"]["openai"]["present"] is False

    serialized = json.dumps(report)
    summary = render_greenfield_preflight_summary(report)
    assert sentinel_val not in serialized
    assert sentinel_val not in summary


def test_plugins_dir_absent_and_present(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    missing_plugins = tmp_path / "missing-plugins"
    report_missing = run_greenfield_preflight(
        tmp_path,
        env={},
        plugins_dir=missing_plugins,
    )
    assert report_missing["plugin_manifests"]["checked"] is True
    assert report_missing["plugin_manifests"]["exists"] is False
    assert report_missing["plugin_manifests"]["count"] == 0

    plugins_dir = tmp_path / "present-plugins"
    claude_dir = plugins_dir / "sample-plugin" / ".claude-plugin"
    claude_dir.mkdir(parents=True)
    (claude_dir / "plugin.json").write_text(
        json.dumps({"name": "sample-plugin"}),
        encoding="utf-8",
    )
    report_present = run_greenfield_preflight(
        tmp_path,
        env={},
        plugins_dir=plugins_dir,
    )
    assert report_present["plugin_manifests"]["checked"] is True
    assert report_present["plugin_manifests"]["exists"] is True
    assert report_present["plugin_manifests"]["count"] == 1
    assert report_present["plugin_manifests"]["fractalpus_plugin_found"] is False
