"""Regression tests for ZV-1 (#7892): bounded `upgrade --local-main` traversal."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.commands import upgrade_cmd
from fractalpus.upgrade_cells import local_main_sync as lms
from fractalpus.upgrade_cells.activation_receipt import PLUGIN_RECEIPT_NAME

_EXCLUDED_TREES = (
    ".worktrees",
    ".git",
    "target",
    "node_modules",
    "__pycache__",
    ".venv",
    ".ops",
    "~temp",
)


def _populate_excluded_trees(root: Path) -> None:
    for name in _EXCLUDED_TREES:
        nested = root / name / "deep" / "nested"
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "canary.txt").write_text("do-not-visit\n", encoding="utf-8")


def test_sync_plugin_tree_incremental_prunes_excluded_dirs_in_src_and_dst(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()

    # Valid source file and tilde temp debris in src.
    (src / "plugin.json").write_text('{"version": "1.2.3"}\n', encoding="utf-8")
    (src / "~tmp_debris.py").write_text("ignore\n", encoding="utf-8")
    _populate_excluded_trees(src)

    # Stale file and nested empty dir in dst, plus root receipt that must survive.
    (dst / PLUGIN_RECEIPT_NAME).write_text('{"activated_version": "1.2.2"}\n', encoding="utf-8")
    stale_dir = dst / "stale" / "sub"
    stale_dir.mkdir(parents=True)
    (stale_dir / "old.txt").write_text("old\n", encoding="utf-8")
    _populate_excluded_trees(dst)

    visited_dirs: list[str] = []
    real_walk = os.walk

    def _spy_walk(top: os.PathLike[str] | str, *args: object, **kwargs: object):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(dirpath)
            yield dirpath, dirnames, filenames

    with patch("fractalpus.upgrade_cells.local_main_sync.os.walk", side_effect=_spy_walk):
        result = lms.sync_plugin_tree_incremental(src, dst, use_hardlinks=False)

    assert result["ok"] is True
    for excluded in _EXCLUDED_TREES:
        assert not any(
            excluded in Path(d).parts for d in visited_dirs
        ), f"os.walk descended into excluded directory {excluded!r}: {visited_dirs}"

    assert (dst / "plugin.json").is_file()
    assert not (dst / "~tmp_debris.py").exists()
    assert (dst / PLUGIN_RECEIPT_NAME).is_file()
    assert not (dst / "stale").exists()


def test_sync_plugin_tree_incremental_uses_followlinks_false(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "a.txt").write_text("ok\n", encoding="utf-8")

    # Optionally create a symlink cycle if platform/privileges permit.
    loop_link = src / "loop"
    try:
        loop_link.symlink_to(src, target_is_directory=True)
    except (OSError, NotImplementedError):
        pass

    observed_kwargs: list[dict[str, object]] = []
    real_walk = os.walk

    def _spy_walk(top: os.PathLike[str] | str, *args: object, **kwargs: object):
        observed_kwargs.append(dict(kwargs))
        yield from real_walk(top, *args, **kwargs)

    with patch("fractalpus.upgrade_cells.local_main_sync.os.walk", side_effect=_spy_walk):
        result = lms.sync_plugin_tree_incremental(src, dst, use_hardlinks=False)

    assert result["ok"] is True
    assert observed_kwargs
    assert all(kw.get("topdown") is True for kw in observed_kwargs)
    assert all(kw.get("followlinks") is False for kw in observed_kwargs)


def test_run_local_main_with_full_sync_skip_wheel_skip_native_bounded(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    plugins = home / ".gemini" / "config" / "plugins"
    (repo / ".ops").mkdir(parents=True)
    (repo / ".ops" / "fractalpus.lock.json").write_text(
        json.dumps({"schema_version": "1.0", "installed_version": "1.0.0"}) + "\n",
        encoding="utf-8",
    )
    (repo / "plugin.json").write_text(json.dumps({"version": "1.2.3"}) + "\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )
    (plugins / "fractalpus").mkdir(parents=True)
    (plugins / "fractalpus" / "plugin.json").write_text(
        json.dumps({"version": "1.2.3"}) + "\n", encoding="utf-8"
    )
    _populate_excluded_trees(repo)
    _populate_excluded_trees(plugins / "fractalpus")

    args = argparse.Namespace(
        repo=str(repo),
        repo_root=str(repo),
        plugins_dir=str(plugins),
        home_dir=str(home),
        dry_run=False,
        json=True,
        skip_wheel=True,
        skip_native=True,
        force_deps=False,
    )

    def _fake_runner(_ns: argparse.Namespace) -> int:
        print(json.dumps({"ok": True}))
        return 0

    def _fake_prober(_exe: str | Path) -> dict[str, object]:
        return {"ok": True, "version": "1.2.3", "is_site_packages": True}

    def _fake_git(_root: Path, *git_args: str, **_kwargs: object) -> SimpleNamespace:
        if git_args[:2] == ("rev-parse", "HEAD"):
            return SimpleNamespace(returncode=0, stdout="deadbeef12345678\n")
        return SimpleNamespace(returncode=0, stdout="")

    with (
        patch("fractalpus.upgrade_cells.local_main_sync._read_repo_version", return_value="1.2.3"),
        patch("fractalpus.upgrade_cells.local_main_sync._run_git", side_effect=_fake_git),
        patch(
            "fractalpus.upgrade_cells.local_main_sync.evict_shadow_plugin_dirs_resilient",
            return_value={"ok": True, "degraded": False, "evicted": [], "deferred": []},
        ),
    ):
        result = lms.run_local_main_with_full_sync(
            args,
            upgrade_runner=_fake_runner,
            repo_root=repo,
            plugins_dir=plugins,
            home_dir=home,
            python_prober=_fake_prober,
        )

    assert result["ok"] is True
    assert result["rc"] == 0
    lock_data = json.loads((repo / ".ops" / "fractalpus.lock.json").read_text(encoding="utf-8"))
    assert lock_data["installed_version"] == "1.2.3"
    assert lock_data["commit_sha"] == "deadbeef12345678"
    assert result["receipt_paths"]


def test_prune_stale_skill_dirs_does_not_descend_into_symlink_or_junction(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    (src / "skills" / "keep").mkdir(parents=True)
    (dst / "skills" / "keep").mkdir(parents=True)
    (dst / "skills" / "stale_regular").mkdir(parents=True)
    (dst / "skills" / "stale_regular" / "SKILL.md").write_text("stale\n", encoding="utf-8")

    external_target = tmp_path / "external_target"
    external_target.mkdir()
    sentinel = external_target / "must_survive.txt"
    sentinel.write_text("safe\n", encoding="utf-8")

    linked_skill = dst / "skills" / "stale_link"
    try:
        linked_skill.symlink_to(external_target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted in this environment")

    res = lms.prune_stale_skill_dirs(src, dst, dry_run=False)
    assert res["ok"] is True
    assert "stale_regular" in res["pruned_skill_dirs"]
    assert "stale_link" in res["pruned_skill_dirs"]
    assert not (dst / "skills" / "stale_regular").exists()
    assert not linked_skill.exists()
    assert sentinel.is_file()


def test_upgrade_cmd_local_main_json_bounded(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    home = tmp_path / "home"
    plugins = home / ".gemini" / "config" / "plugins"
    repo.mkdir()
    (plugins / "fractalpus").mkdir(parents=True)

    args = argparse.Namespace(
        heal=False,
        home_dir=None,
        local_main=True,
        check=False,
        dry_run=False,
        json=True,
        repo=str(repo),
        repo_root=str(repo),
        plugins_dir=str(plugins),
        skip_wheel=True,
        skip_native=True,
        rebuild_native=False,
        verify_live_release=False,
    )

    fake_result = {
        "ok": True,
        "rc": 0,
        "stage_timings": {"download_ms": 0.0, "wheel_install_ms": 0.0, "plugin_sync_ms": 1.0, "canary_ms": 0.5, "total_ms": 1.5},
    }

    with (
        patch("fractalpus.commands.upgrade_cmd._run_local_main_sync_upgrade", return_value=fake_result),
        patch(
            "fractalpus.commands.upgrade_cmd._stamp_installed_plugin_hooks_json",
            return_value={"ok": True, "skipped": True, "reason": "hooks_json_absent"},
        ),
    ):
        rc = upgrade_cmd.cmd_upgrade(args)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["rc"] == 0
    assert payload["stage_timings"]["total_ms"] >= 0.0
