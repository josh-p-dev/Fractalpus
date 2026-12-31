"""Tests for stale skill directory pruning during local-main plugin sync."""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.local_main_sync import (
    prune_stale_skill_dirs,
    run_local_main_with_full_sync,
    sync_plugin_tree_incremental,
)


def _make_readonly(path: Path) -> None:
    os.chmod(path, stat.S_IREAD)


def _make_skill_dir(root: Path, name: str, content: str = "# skill\n") -> Path:
    skill_dir = root / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(content, encoding="utf-8")
    return skill_dir


def test_prune_stale_skill_dirs_removes_nested_pycache_and_readonly(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _make_skill_dir(source, "alpha", "# alpha\n")

    _make_skill_dir(dest, "alpha", "# alpha\n")
    stale = _make_skill_dir(dest, "obsolete-skill", "# stale\n")
    nested = stale / "references" / "deep"
    nested.mkdir(parents=True)
    ro_file = nested / "notes.md"
    ro_file.write_text("readonly", encoding="utf-8")
    _make_readonly(ro_file)

    pycache = stale / "__pycache__"
    pycache.mkdir()
    pyc_file = pycache / "helper.cpython-311.pyc"
    pyc_file.write_bytes(b"\x00\x01\x02")
    _make_readonly(pyc_file)

    result = prune_stale_skill_dirs(source, dest)

    assert result["ok"] is True
    assert result["pruned_skill_dirs"] == ["obsolete-skill"]
    assert result["kept_skill_dirs"] == ["alpha"]
    assert result["dry_run"] is False
    assert result["warnings"] == []
    assert not stale.exists()
    assert (dest / "skills" / "alpha" / "SKILL.md").exists()


def test_prune_stale_skill_dirs_preserves_canonical_and_siblings(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _make_skill_dir(source, "keep-a")
    _make_skill_dir(source, "keep-b")

    _make_skill_dir(dest, "keep-a", "# keep-a\n")
    _make_skill_dir(dest, "keep-b", "# keep-b\n")
    _make_skill_dir(dest, "stale-one")

    sibling_file = dest / "plugin.json"
    sibling_file.write_text('{"version": "0.1.0"}\n', encoding="utf-8")
    sibling_dir = dest / "hooks"
    sibling_dir.mkdir(parents=True)
    (sibling_dir / "hook.py").write_text("# hook\n", encoding="utf-8")

    result = prune_stale_skill_dirs(source, dest)

    assert result["ok"] is True
    assert result["pruned_skill_dirs"] == ["stale-one"]
    assert result["kept_skill_dirs"] == ["keep-a", "keep-b"]
    assert (dest / "skills" / "keep-a" / "SKILL.md").read_text(encoding="utf-8") == "# keep-a\n"
    assert (dest / "skills" / "keep-b" / "SKILL.md").read_text(encoding="utf-8") == "# keep-b\n"
    assert not (dest / "skills" / "stale-one").exists()
    assert sibling_file.exists()
    assert (sibling_dir / "hook.py").exists()


def test_prune_stale_skill_dirs_dry_run_does_not_delete(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _make_skill_dir(source, "keep")
    _make_skill_dir(dest, "keep")
    stale = _make_skill_dir(dest, "remove-me")

    result = prune_stale_skill_dirs(source, dest, dry_run=True)

    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["pruned_skill_dirs"] == ["remove-me"]
    assert result["kept_skill_dirs"] == ["keep"]
    assert stale.exists()
    assert (stale / "SKILL.md").exists()


def test_prune_stale_skill_dirs_missing_dest_skills(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _make_skill_dir(source, "keep")
    dest.mkdir()

    result = prune_stale_skill_dirs(source, dest)

    assert result["ok"] is True
    assert result["skipped"] == "dest_skills_missing"
    assert result["pruned_skill_dirs"] == []
    assert result["kept_skill_dirs"] == []


def test_prune_stale_skill_dirs_missing_source_skills_preserves_dest(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    source.mkdir()
    existing = _make_skill_dir(dest, "preserve-me")

    result = prune_stale_skill_dirs(source, dest)

    assert result["ok"] is True
    assert result["skipped"] == "source_skills_missing"
    assert result["pruned_skill_dirs"] == []
    assert existing.exists()


def test_prune_stale_skill_dirs_empty_skills_dirs(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    (source / "skills").mkdir(parents=True)
    (dest / "skills").mkdir(parents=True)

    result = prune_stale_skill_dirs(source, dest)

    assert result["ok"] is True
    assert result["pruned_skill_dirs"] == []
    assert result["kept_skill_dirs"] == []
    assert result["warnings"] == []


def test_prune_stale_skill_dirs_leaves_regular_files_untouched(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _make_skill_dir(source, "keep")
    _make_skill_dir(dest, "keep")
    regular_file = dest / "skills" / "README.md"
    regular_file.write_text("notes", encoding="utf-8")

    result = prune_stale_skill_dirs(source, dest)

    assert result["ok"] is True
    assert result["pruned_skill_dirs"] == []
    assert result["kept_skill_dirs"] == ["keep"]
    assert regular_file.exists()
    assert regular_file.read_text(encoding="utf-8") == "notes"


def test_prune_stale_skill_dirs_unlinks_symlink_preserving_target(tmp_path: Path) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    external_target = tmp_path / "external_skill_target"
    external_target.mkdir()
    sentinel = external_target / "data.txt"
    sentinel.write_text("do not delete", encoding="utf-8")

    _make_skill_dir(source, "keep")
    _make_skill_dir(dest, "keep")

    link_path = dest / "skills" / "linked-stale"
    try:
        link_path.symlink_to(external_target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted in this environment")

    result = prune_stale_skill_dirs(source, dest)

    assert result["ok"] is True
    assert result["pruned_skill_dirs"] == ["linked-stale"]
    assert not link_path.exists()
    assert not link_path.is_symlink()
    assert external_target.exists()
    assert sentinel.read_text(encoding="utf-8") == "do not delete"


def test_sync_plugin_tree_incremental_prunes_stale_skills_and_updates_files(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    dest = tmp_path / "dest"
    _make_skill_dir(source, "keep", "# updated\n")
    _make_skill_dir(dest, "keep", "# old\n")

    stale = _make_skill_dir(dest, "stale-skill", "# old\n")
    ro_file = stale / "readonly.txt"
    ro_file.write_text("ro", encoding="utf-8")
    _make_readonly(ro_file)
    pycache = stale / "__pycache__"
    pycache.mkdir()
    (pycache / "mod.pyc").write_bytes(b"\x01")

    dry_res = sync_plugin_tree_incremental(source, dest, dry_run=True)
    assert dry_res["ok"] is True
    assert dry_res["pruned_skill_dirs"] == ["stale-skill"]
    assert dry_res["skill_prune"]["dry_run"] is True
    assert stale.exists()
    assert (dest / "skills" / "keep" / "SKILL.md").read_text(encoding="utf-8") == "# old\n"

    res = sync_plugin_tree_incremental(source, dest)
    assert res["ok"] is True
    assert res["pruned_skill_dirs"] == ["stale-skill"]
    assert res["skill_prune"]["ok"] is True
    assert res["skill_prune"]["pruned_skill_dirs"] == ["stale-skill"]
    assert res["updated_count"] >= 1
    assert not stale.exists()
    assert (dest / "skills" / "keep" / "SKILL.md").read_text(encoding="utf-8") == "# updated\n"


def _make_args(**overrides: object) -> argparse.Namespace:
    defaults: dict[str, object] = {
        "dry_run": False,
        "json": False,
        "skip_native": True,
        "skip_wheel": True,
        "force_deps": False,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_run_local_main_with_full_sync_prunes_stale_skills(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    home_dir = tmp_path / "home"
    plugins_dir = tmp_path / "plugins"
    home_dir.mkdir()
    _make_skill_dir(repo_root, "canonical")
    (repo_root / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )

    plugin_dest = plugins_dir / "fractalpus"
    _make_skill_dir(plugin_dest, "canonical")
    stale = _make_skill_dir(plugin_dest, "legacy-skill")

    def _fake_prober(_exe: str | Path) -> dict[str, object]:
        return {"ok": True, "version": "9.9.9", "is_site_packages": True}

    result = run_local_main_with_full_sync(
        _make_args(),
        upgrade_runner=lambda _args: 0,
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        home_dir=home_dir,
        python_prober=_fake_prober,
    )

    assert result["pruned_skill_dirs"] == ["legacy-skill"]
    assert result["skill_prune"]["ok"] is True
    assert result["skill_prune"]["pruned_skill_dirs"] == ["legacy-skill"]
    assert not stale.exists()
    assert (plugin_dest / "skills" / "canonical" / "SKILL.md").exists()


def test_run_local_main_with_full_sync_dry_run_and_failed_runner(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    home_dir = tmp_path / "home"
    plugins_dir = tmp_path / "plugins"
    home_dir.mkdir()
    _make_skill_dir(repo_root, "canonical")
    (repo_root / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )

    plugin_dest = plugins_dir / "fractalpus"
    _make_skill_dir(plugin_dest, "canonical")
    stale = _make_skill_dir(plugin_dest, "legacy-skill")

    def _fake_prober(_exe: str | Path) -> dict[str, object]:
        return {"ok": True, "version": "9.9.9", "is_site_packages": True}

    dry_result = run_local_main_with_full_sync(
        _make_args(dry_run=True),
        upgrade_runner=lambda _args: 0,
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        home_dir=home_dir,
        python_prober=_fake_prober,
    )
    assert dry_result["pruned_skill_dirs"] == ["legacy-skill"]
    assert dry_result["skill_prune"]["dry_run"] is True
    assert stale.exists()

    fail_result = run_local_main_with_full_sync(
        _make_args(),
        upgrade_runner=lambda _args: 1,
        repo_root=repo_root,
        plugins_dir=plugins_dir,
        home_dir=home_dir,
        python_prober=_fake_prober,
    )
    assert fail_result["pruned_skill_dirs"] == []
    assert fail_result["skill_prune"]["skipped"] == "upgrade_failed"
    assert stale.exists()
